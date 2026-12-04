"""验证大索引投影的原 JSONL 证据边界（锚定源走持久偏移页）。"""
from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.memory_archive import compact_tool_output_refs as compact
from agent_py_agent.agent.memory_archive import tool_output_externalizer as writer
from agent_py_agent.agent.memory_archive.artifact import offset_pages, reader
from agent_py_agent.agent.memory_archive.artifact.offset_index import tolerant_json
from agent_py_agent.agent.tooling.artifact import ReadArtifactTool


def _fixture(tmp_path, monkeypatch):
    indexes = offset_pages.ArtifactOffsetPages(
        reader._INDEX_LITERAL_FIELDS, tolerant_json,
        scope_fields=("conversation_request_id", "request_id", "run_id", "task_id"),
    )
    monkeypatch.setattr(reader, "_ARTIFACT_PAGES", indexes)
    monkeypatch.setattr(reader, "ARTIFACT_OFFSET_MIN_BYTES", 100)
    monkeypatch.setattr(writer, "ARTIFACT_OFFSET_MIN_BYTES", 100)
    # 缩小直扫上限，让小夹具也走持久页的后台首建与请求路径有界扩展。
    monkeypatch.setattr(offset_pages, "ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES", 100)
    source = tmp_path / "blobs/tool_outputs/index.jsonl"
    return indexes, source


def _write(root, call):
    return writer.externalize_tool_output_record(writer.ExternalizeToolOutputRequest(
        root=root, tool="read_file", call_id=call, output=f"body-{call}", ok=True,
        run_id="current-run", request_id="original-request", conversation_request_id="original-request",
        attempt_id="attempt-1", turn_id="turn-1", force_externalize=True,
    ))


def _read(root, ref):
    request = reader.ReadToolOutputArtifactRequest(root, ref, run_id="current-run", scope_mode="current_run")
    deadline = time.monotonic() + 55
    while True:
        current = reader.read_tool_output_artifact(request)
        if current.get("index_state") not in {"initializing", "saturated"}:
            return current
        if time.monotonic() >= deadline:
            pytest.fail(f"isolated projection did not reach readiness: {current}")
        time.sleep(.05)


def _ready(indexes, root, source, result):
    assert result["ok"], result
    deadline = time.monotonic() + 55
    while time.monotonic() < deadline:
        if _covered(indexes, source):
            return
        time.sleep(.01)
    raise AssertionError("stable index generation was not published")


def _covered(indexes, source):
    """持久页清单覆盖当前源长度，且没有后台构建在途。"""
    doc = source.with_name(offset_pages.pages_doc_name(source.name))
    with indexes._lock:
        building = bool(indexes._building)
    return not building and doc.exists() and json.loads(doc.read_bytes())["covered"] == source.stat().st_size


def _cold_scans(monkeypatch, hold=None):
    """记录从 0 开始的整源扫描（首建/重建）；追加扩展从覆盖水位开始，不计入。"""
    scans = []
    original = offset_pages._scan_run

    def scan(descriptor, start, limit, size, decode, references, digest):
        if start == 0:
            scans.append(size)
            if hold is not None:
                hold()
        return original(descriptor, start, limit, size, decode, references, digest)

    monkeypatch.setattr(offset_pages, "_scan_run", scan)
    return scans


def test_writer_append_projects_only_new_bytes(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    _ready(indexes, tmp_path, source, _read(tmp_path, first["scoped_call_id"]))
    old_size = source.stat().st_size
    second = _write(tmp_path, "second")
    third = _write(tmp_path, "third")
    scans = _cold_scans(monkeypatch)
    _ready(indexes, tmp_path, source, _read(tmp_path, third["scoped_call_id"]))
    assert _read(tmp_path, second["scoped_call_id"])["content"] == "body-second"
    assert _read(tmp_path, first["scoped_call_id"])["content"] == "body-first"
    assert not scans
    witness = source.with_name(writer.ARTIFACT_OFFSET_APPEND_WITNESS_FILE)
    links = json.loads(witness.read_bytes())
    assert links[0][0][2] == old_size
    assert witness.stat().st_mode & 0o777 == 0o600


def test_bypass_edit_plus_writer_append_cannot_preserve_old_negative(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    _ready(indexes, tmp_path, source, _read(tmp_path, first["scoped_call_id"]))
    other = first["scoped_call_id"].replace("first", "other")
    assert _read(tmp_path, other)["error_code"] == "artifact_not_registered"
    original = source.stat()
    source.write_bytes(source.read_bytes().replace(first["scoped_call_id"].encode(), other.encode()))
    os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert source.stat().st_ino == original.st_ino
    _write(tmp_path, "third")
    _ready(indexes, tmp_path, source, _read(tmp_path, other))
    assert _read(tmp_path, first["scoped_call_id"])["error_code"] == "artifact_not_registered"


def test_digest_mismatch_rebuilds_without_exposing_unverified_record(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    _ready(indexes, tmp_path, source, _read(tmp_path, first["scoped_call_id"]))
    _entered, release, published, scans = _hold_projection(indexes, monkeypatch)
    _tamper_row_digests(source)
    try:
        rejected = reader.read_tool_output_artifact(_requested(tmp_path, first["scoped_call_id"]))
        assert rejected["error_code"] == "artifact_unreadable"
        assert not rejected["reads_artifact_body"]
    finally:
        release.set()
    assert published.wait(60)
    assert len(scans) == 1
    assert reader.read_tool_output_artifact(_requested(tmp_path, first["scoped_call_id"]))["content"] == "body-first"


def _tamper_row_digests(source):
    """改写持久页每行的 SHA-256（不在 run 头摘要覆盖内），只有回源逐行核验能发现。"""
    doc = json.loads(source.with_name(offset_pages.pages_doc_name(source.name)).read_bytes())
    for run in doc["runs"]:
        *_, digests_at, total = offset_pages._run_layout(run["bits"], run["rows"], run["refs"])
        path = source.with_name(run["name"])
        data = bytearray(path.read_bytes())
        assert len(data) == total
        for offset in range(digests_at, total, 32):
            data[offset] ^= 0xFF
        path.write_bytes(bytes(data))


def test_recovery_and_compact_read_verified_active_ref_window(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    before = _write(tmp_path, "before")
    bound = source.stat()
    active = _write(tmp_path, "active")
    _ready(indexes, tmp_path, source, _read(tmp_path, active["scoped_call_id"]))

    def reject_full_read(*_args, **_kwargs):
        raise AssertionError("the warm, verified generation must supply compact references")

    monkeypatch.setattr(compact, "iter_prescreened_tool_index_lines", reject_full_read)
    mark = [bound.st_dev, bound.st_ino, bound.st_size]
    refs = compact.tool_source_refs(
        tmp_path, {"conversation_request_id": "original-request"},
        index_paths=(source,), marks={str(source): mark},
    )
    assert [item["call_id"] for item in refs["tool_outputs"]] == ["active"]
    records = compact.carried_tool_call_records_for_requests(
        [compact.CarriedIndexSource(tmp_path, "owner")], ["original-request"],
    )
    assert [record["call_id"] for record in records.records] == ["before", "active"]
    assert not records.unreadable_sources
    assert _read(tmp_path, before["scoped_call_id"])["ok"]
    assert _read(tmp_path, active["scoped_call_id"])["ok"]


def test_hot_primary_hit_and_proven_miss_authenticate_index_once(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    _ready(indexes, tmp_path, source, _read(tmp_path, first["scoped_call_id"]))
    opened = []
    original = reader._ArtifactIndexSource.open

    def observed(self, mode, **options):
        opened.append(self.path)
        return original(self, mode, **options)

    monkeypatch.setattr(reader._ArtifactIndexSource, "open", observed)
    assert _read(tmp_path, first["scoped_call_id"])["content"] == "body-first"
    assert opened == [source]
    opened.clear()

    def unexpected_full_lookup(*args, **kwargs):
        pytest.fail("all discovered sources have already been checked")

    monkeypatch.setattr(reader, "_find_index_record", unexpected_full_lookup)
    assert _read(tmp_path, "current-run:absent")["error_code"] == "artifact_not_registered"
    assert opened == [source]


def test_warm_negative_hint_revalidates_after_source_discovery(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    _ready(indexes, tmp_path, source, _read(tmp_path, first["scoped_call_id"]))
    original_discover = reader.historical_tool_output_index_paths

    def discover(root):
        _write(tmp_path, "new")
        return original_discover(root)

    monkeypatch.setattr(reader, "historical_tool_output_index_paths", discover)
    result = _read(tmp_path, "current-run:new")
    assert result["content"] == "body-new"


def test_cold_scoped_hit_does_not_scan_original_bytes_on_reader(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    monkeypatch.setattr(indexes, "lookup", lambda *_args, **_kwargs: None)

    def forbidden(*_args, **_kwargs):
        pytest.fail("a foreground cold reader opened the legacy parser")

    monkeypatch.setattr(reader, "iter_decoded_tool_index_objects", forbidden)
    request = reader.ReadToolOutputArtifactRequest(tmp_path, first["scoped_call_id"], run_id="current-run")
    result = reader.read_tool_output_artifact(request)
    assert result["error_code"] == "artifact_unreadable"
    assert result["index_state"] == "initializing"
    assert result["retry_after_ms"] > 0
    assert result["reads_artifact_body"] is False


def _requested(root, ref):
    return reader.ReadToolOutputArtifactRequest(root, ref, run_id="current-run", scope_mode="current_run")


@pytest.mark.parametrize("replacement", ["root", "parent", "index", "missing"])
def test_prepared_artifact_rechecks_current_directories_and_index(tmp_path, monkeypatch, replacement):
    root = tmp_path / "active"
    indexes, source = _fixture(root, monkeypatch)
    result = _write(root, "first")
    request = _requested(root, result["scoped_call_id"])
    _ready(indexes, root, source, _read(root, request.artifact_ref))
    prepared = reader.prepare_tool_output_artifact_read(request)
    assert prepared.primary_binding is not None

    if replacement == "root":
        root.rename(tmp_path / "old_root")
        root.mkdir()
    elif replacement == "parent":
        # 即便恢复相同索引 inode，工具输出目录换代也要重新验证。
        old = source.parent.with_name("old_tool_outputs")
        source.parent.rename(old)
        source.parent.mkdir()
        (old / source.name).rename(source)
    elif replacement == "index":
        temporary = source.with_suffix(".next")
        temporary.write_text("{}\n", encoding="utf-8")
        temporary.replace(source)
    else:
        source.unlink()

    actual = reader.read_tool_output_artifact(request, prepared=prepared)
    assert not actual["ok"]
    if actual.get("index_state") == "initializing":
        assert not actual["reads_artifact_body"]
        actual = _read(root, request.artifact_ref)
    expected = "artifact_missing" if replacement == "parent" else "artifact_not_registered"
    assert actual["error_code"] == expected


def test_prepared_hit_does_not_follow_replaced_parent_alias(tmp_path, monkeypatch):
    root = tmp_path / "active"
    indexes, source = _fixture(root, monkeypatch)
    result = _write(root, "first")
    request = _requested(root, result["scoped_call_id"])
    _ready(indexes, root, source, _read(root, request.artifact_ref))
    prepared = reader.prepare_tool_output_artifact_read(request)
    assert prepared.primary_binding is not None

    parked = tmp_path / "parked"
    source.parent.rename(parked)
    source.parent.symlink_to(parked, target_is_directory=True)
    actual = reader.read_tool_output_artifact(request, prepared=prepared)
    assert not actual["ok"]
    assert not actual["reads_artifact_body"]


def test_prepared_absence_reopens_changed_primary_generation(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    _ready(indexes, tmp_path, source, _read(tmp_path, first["scoped_call_id"]))
    request = _requested(tmp_path, "current-run:new")
    prepared = reader.prepare_tool_output_artifact_read(request)
    assert prepared.primary_binding is not None
    assert prepared.record is None
    _write(tmp_path, "new")
    actual = reader.read_tool_output_artifact(request, prepared=prepared)
    assert actual.get("error_code") != "artifact_not_registered"
    if not actual["ok"]:
        actual = _read(tmp_path, request.artifact_ref)
    assert actual["content"] == "body-new"


def test_mid_read_parent_replacement_discards_parked_fd_contents(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    request = _requested(tmp_path, first["scoped_call_id"])
    _ready(indexes, tmp_path, source, _read(tmp_path, request.artifact_ref))
    prepared = reader.prepare_tool_output_artifact_read(request)
    assert prepared.primary_binding is not None
    original = reader._openat_file
    parked_directory = source.parent.with_name("parked_tool_outputs")

    def move_parent(parent_fd, name, flags, mode, **options):
        source.parent.rename(parked_directory)
        return original(parent_fd, name, flags, mode, **options)

    monkeypatch.setattr(reader, "_openat_file", move_parent)
    result = reader.read_tool_output_artifact(request, prepared=prepared)
    assert result["error_code"] == "artifact_not_registered"
    assert not result["reads_artifact_body"]



def test_bound_wrapper_replacement_after_first_stat_is_rejected(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    request = _requested(tmp_path, first["scoped_call_id"])
    _ready(indexes, tmp_path, source, _read(tmp_path, request.artifact_ref))
    prepared = reader.prepare_tool_output_artifact_read(request)
    assert prepared.primary_binding is not None
    wrapper = type(source)(prepared.record["path"])
    successor = wrapper.with_suffix(".next")
    successor.write_bytes(wrapper.read_bytes())
    original = reader._openat_file

    def replace_wrapper(parent_fd, name, flags, mode, **options):
        assert name == wrapper.name
        successor.replace(wrapper)
        return original(parent_fd, name, flags, mode, **options)

    monkeypatch.setattr(reader, "_openat_file", replace_wrapper)
    result = reader.read_tool_output_artifact(request, prepared=prepared)
    assert result["error_code"] == "artifact_unreadable"
    assert not result["reads_artifact_body"]


def _hold_projection(indexes, monkeypatch):
    entered, release, published = threading.Event(), threading.Event(), threading.Event()
    original_build = indexes._build

    def hold():
        entered.set()
        release.wait()

    def tracked_build(*args, **kwargs):
        try:
            return original_build(*args, **kwargs)
        finally:
            published.set()

    scans = _cold_scans(monkeypatch, hold)
    monkeypatch.setattr(indexes, "_build", tracked_build)
    return entered, release, published, scans


def test_legacy_cold_requests_share_one_background_source_pass(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    entered, release, published, scans = _hold_projection(indexes, monkeypatch)
    requests = [_requested(tmp_path, first["scoped_call_id"] if index % 2 else "current-run:absent")
                for index in range(60)]
    try:
        with ThreadPoolExecutor(max_workers=60) as workers:
            outcomes = list(workers.map(reader.read_tool_output_artifact, requests))
        assert entered.wait(5)
        assert len(scans) == 1
        assert all(outcome.get("index_state") == "initializing" for outcome in outcomes)
        assert all(outcome["reads_artifact_body"] is False for outcome in outcomes)
    finally:
        release.set()
    assert published.wait(60), "claimed build did not finish after release"
    assert _covered(indexes, source)
    assert reader.read_tool_output_artifact(_requested(tmp_path, first["scoped_call_id"]))["ok"]
    assert reader.read_tool_output_artifact(_requested(tmp_path, "current-run:absent"))["error_code"] == "artifact_not_registered"


def test_published_scope_tail_is_readable_before_complete_projection(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    _write(tmp_path, "first")
    latest = _write(tmp_path, "new")
    entered, release, published, scans = _hold_projection(indexes, monkeypatch)
    try:
        latest_request = _requested(tmp_path, latest["scoped_call_id"])
        assert reader.read_tool_output_artifact(latest_request)["content"] == "body-new"
        assert entered.wait(20)
        assert reader.read_tool_output_artifact(_requested(tmp_path, "current-run:first"))["index_state"] == "initializing"
        assert reader.read_tool_output_artifact(_requested(tmp_path, "current-run:absent"))["index_state"] == "initializing"
    finally:
        release.set()
    assert published.wait(60), "claimed build did not finish after release"
    assert len(scans) == 1
    assert _covered(indexes, source)
    assert reader.read_tool_output_artifact(_requested(tmp_path, "current-run:first"))["ok"]



def test_public_read_artifact_serializes_deferred_source_without_identity_or_budget(tmp_path, monkeypatch):
    indexes, _source = _fixture(tmp_path, monkeypatch)
    first = _write(tmp_path, "first")
    monkeypatch.setattr(indexes, "lookup", lambda *_args, **_kwargs: None)
    tool = ReadArtifactTool(tmp_path, artifact_read_budget_max_chars=30, default_read_chars=15)
    params = {
        "artifact_ref": first["scoped_call_id"], "run_id": "current-run",
        "request_id": "original-request", "__artifact_read_scope_mode": "current_run", "max_chars": 15,
    }
    outcome = tool.execute(params)
    payload = json.loads(outcome.output)
    assert outcome.error_code == "ARTIFACT_UNREADABLE"
    assert payload["index_state"] == "initializing"
    assert payload["retry_after_ms"] == 250
    assert payload["artifact_ref"] == first["scoped_call_id"]
    assert payload["reads_artifact_body"] is False
    assert "未消耗正文字符额度" in payload["message"]
    assert "原 artifact_ref" in payload["message"]
    assert "run_id" not in payload and "request_id" not in payload and "artifact_path" not in payload
    assert str(tmp_path) not in outcome.output
    assert not tool.read_budget._used_by_run and not tool.read_budget._pending


def test_lookup_racing_with_publication_remains_retryable(tmp_path, monkeypatch):
    indexes, source = _fixture(tmp_path, monkeypatch)
    artifact = _write(tmp_path, "first")
    ref = artifact["scoped_call_id"]
    _ready(indexes, tmp_path, source, _read(tmp_path, ref))
    original = indexes.lookup
    with monkeypatch.context() as race:
        race.setattr(indexes, "lookup", lambda *_args, **_kwargs: None)
        # 模拟 lookup 之后、取状态之前，本代次恰由后台发表。
        pending = reader.read_tool_output_artifact(_requested(tmp_path, ref))
    assert pending["index_state"] == "initializing"
    assert pending["retry_after_ms"] is not None
    assert not pending["reads_artifact_body"]
    assert indexes.lookup == original
    assert reader.read_tool_output_artifact(_requested(tmp_path, ref))["content"] == "body-first"
