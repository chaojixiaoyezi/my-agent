# LLM: 用真实外置写者、真实公开读口和 tool_outputs 通道验证持久偏移页；只把直读门槛与旧 512 MiB 断崖按比例缩小
#   （monkeypatch 同一常量，代码路径不变），计量用 pread/索引 FD 读字节与解码行数，不用耗时判定。
# 模块用途: 覆盖大源有界查找、跨进程复用、追加扩页、截断/替换/原位改写失效、坏页拒用重建、隐式未命中跳过封存段与回滚读取。
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.common import tool_index_stream
from agent_py_agent.agent.memory_archive import tool_output_externalizer
from agent_py_agent.agent.memory_archive.artifact import offset_index, reader
from agent_py_agent.agent.memory_archive.tool_output_externalizer import (
    ExternalizeToolOutputRequest,
    _append_index_with_witness,
    externalize_tool_output_record,
)
from agent_py_agent.agent.user_space import storage_lanes
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.storage_lanes import (
    STORAGE_LANE_SLICE_BYTES,
    STORAGE_LANE_SLICE_ENTRIES,
    STORAGE_LANE_SLICE_MS,
    StorageLaneBudget,
    StorageLaneRequest,
)

_ROWS = 2000
_PAD = 600
# 缩放后的“旧单源上限”：夹具远大于它，基线会把整个代次判为 unindexable。
_SCALED_CLIFF = 128 * 1024
_ROLLBACK_SRC = Path(os.environ.get("MY_AGENT_ROLLBACK_SRC", "/private/tmp/b2w2-artifact/src_bcbda47d8"))


# 函数用途: 生成一行与真实索引同形状的合成记录（无外置正文）。
def _row(i: int, pad: int = _PAD, *, ref: str | None = None, marker: str = "") -> bytes:
    row = {"call_id": f"call-{i:06d}", "run_id": "run", "scoped_call_id": ref or f"run:call-{i:06d}",
           "status": "ok", "tool": "shell", "marker": marker, "source_input": "x" * pad}
    return (json.dumps(row, sort_keys=True) + "\n").encode()


# 函数用途: 构造 owner 布局：中间一行是真实外置产物，另有同 ref 的前后两条重复记录。
def _owner(tmp_path: Path, rows: int = _ROWS) -> tuple[Path, Path]:
    root = tmp_path / "owner"
    externalize_tool_output_record(ExternalizeToolOutputRequest(
        root=root, tool="shell", call_id="call-target", output="target-body " * 300, ok=True, run_id="run",
        attempt_id="att", turn_id="turn", force_externalize=True))
    index = root / "blobs" / "tool_outputs" / "index.jsonl"
    real = index.read_bytes()
    lines = [_row(i) for i in range(rows)]
    lines[rows // 2] = real
    lines[10] = _row(10, ref="run:dup", marker="first")
    lines[rows - 10] = _row(rows - 10, ref="run:dup", marker="second")
    index.write_bytes(b"".join(lines))
    return root, index


@pytest.fixture
def scaled(monkeypatch):
    monkeypatch.setattr(reader, "ARTIFACT_OFFSET_MIN_BYTES", 64 * 1024)
    # 写者对同一门槛以上的源发表追加见证；与读者同比例缩小。
    monkeypatch.setattr(tool_output_externalizer, "ARTIFACT_OFFSET_MIN_BYTES", 64 * 1024)
    monkeypatch.setattr(offset_index, "ARTIFACT_OFFSET_MAX_SOURCE_BYTES", _SCALED_CLIFF)
    _whole_fixture_units(monkeypatch)


# 函数用途: 放宽请求触发后台单元的额度，让一个单元建完整个夹具（这些用例验证建好之后的页；单元额度另有专测）。
def _whole_fixture_units(monkeypatch) -> None:
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_BYTES", 1 << 30)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 60_000)


# 函数用途: 经公开读口读取一个引用（带当前 run scope）。
def _read(root: Path, ref: str) -> dict:
    request = reader.ReadToolOutputArtifactRequest(root=root, artifact_ref=ref, run_id="run")
    return reader.read_tool_output_artifact(request)


# 函数用途: 重试到索引状态不再是 initializing/saturated（后台建页完成）。
def _settled(root: Path, ref: str) -> dict:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        result = _read(root, ref)
        if result.get("index_state") not in ("initializing", "saturated"):
            return result
        time.sleep(0.02)
    raise AssertionError("artifact index never settled")


# LLM: 计量只在本测试内替换 os.pread、索引 FD 打开与两种解码器；生产代码不含计数器。
# 函数用途: 安装读字节与解码行计数器并返回计数字典。
def _counters(monkeypatch) -> dict:
    counts = {"pread": 0, "handle": 0, "lines": 0, "pread_by_inode": {}}
    real_pread = os.pread

    def pread(fd, size, offset):
        data = real_pread(fd, size, offset)
        counts["pread"] += len(data)
        inode = os.fstat(fd).st_ino
        counts["pread_by_inode"][inode] = counts["pread_by_inode"].get(inode, 0) + len(data)
        return data
    monkeypatch.setattr(os, "pread", pread)

    class CountingRaw(io.RawIOBase):
        def __init__(self, raw):
            self.raw_file = raw

        def readinto(self, buffer):
            count = self.raw_file.readinto(buffer)
            counts["handle"] += count or 0
            return count

        def readable(self):
            return True

        def seekable(self):
            return True

        def seek(self, position, whence=0):
            return self.raw_file.seek(position, whence)

        def tell(self):
            return self.raw_file.tell()

        def fileno(self):
            return self.raw_file.fileno()

        def close(self):
            self.raw_file.close()
            super().close()

    def counting_open(self, mode, *, directory_observations=None):
        options = {} if directory_observations is None else {"directory_observations": directory_observations}
        descriptor = reader.open_readonly_file_beneath(self.root, self.relative_parts, **options)
        return io.BufferedReader(CountingRaw(io.FileIO(descriptor, "rb", closefd=True)))
    monkeypatch.setattr(reader._ArtifactIndexSource, "open", counting_open)
    real_decode = tool_index_stream._decoded_index_value

    def decoded(text):
        counts["lines"] += 1
        return real_decode(text)
    monkeypatch.setattr(tool_index_stream, "_decoded_index_value", decoded)
    for name in ("_ARTIFACT_PAGES", "_ARTIFACT_OFFSETS"):
        holder = getattr(reader, name, None)
        if holder is not None:
            original = holder.decode

            def counted(text, original=original):
                counts["lines"] += 1
                return original(text)
            monkeypatch.setattr(holder, "decode", counted)
    return counts


# 函数用途: 清零计数器。
def _reset(counts: dict) -> None:
    counts.update(pread=0, handle=0, lines=0, pread_by_inode={})


# 函数用途: 读取源旁的偏移页清单。
def _doc(index: Path) -> dict:
    return json.loads((index.parent / f".{index.name}.offsets-v1").read_bytes())


def test_source_above_old_cliff_answers_registered_absent_and_duplicates_with_bounded_reads(tmp_path, scaled,
                                                                                               monkeypatch):
    warm = {}
    for rows in (_ROWS, 4 * _ROWS):
        root, index = _owner(tmp_path / str(rows), rows)
        assert index.stat().st_size > 4 * _SCALED_CLIFF
        assert _settled(root, "run:call-target")["ok"] is True
        counts = _counters(monkeypatch)
        result = _read(root, "run:call-target")
        assert result["ok"] is True and "target-body" in result["content"]
        registered = dict(counts)
        _reset(counts)
        absent = _read(root, "run:absent")
        assert absent["error_code"] == "artifact_not_registered", absent
        warm[rows] = (registered["pread"] + registered["handle"], counts["pread"] + counts["handle"],
                      registered["lines"], counts["lines"])
        request = reader.ReadToolOutputArtifactRequest(root=root, artifact_ref="run:dup", run_id="run")
        assert reader.prepare_tool_output_artifact_read(request).record["marker"] == "second"
        monkeypatch.undo()
        monkeypatch.setattr(reader, "ARTIFACT_OFFSET_MIN_BYTES", 64 * 1024)
        monkeypatch.setattr(offset_index, "ARTIFACT_OFFSET_MAX_SOURCE_BYTES", _SCALED_CLIFF)
        _whole_fixture_units(monkeypatch)
    page = offset_index.ARTIFACT_OFFSET_MAX_CANDIDATES * 8
    for rows, (hit_bytes, miss_bytes, hit_lines, miss_lines) in warm.items():
        # 命中只解码命中行，未命中不解码任何行；读字节 <= c x (页 + 记录)，与源大小无关。
        assert hit_lines <= 2 and miss_lines == 0, warm
        assert hit_bytes <= 4 * (page + 4096) and miss_bytes <= 4 * page, warm
    assert abs(warm[4 * _ROWS][0] - warm[_ROWS][0]) <= 2 * page, warm


def test_pages_are_reused_by_a_second_process_without_rebuild(tmp_path, scaled):
    root, index = _owner(tmp_path)
    assert _settled(root, "run:call-target")["ok"] is True
    doc_path = index.parent / f".{index.name}.offsets-v1"
    before = doc_path.stat().st_mtime_ns
    script = """
import json, sys
from agent_py_agent.agent.common import tool_index_stream
from agent_py_agent.agent.memory_archive.artifact import offset_index, reader
reader.ARTIFACT_OFFSET_MIN_BYTES = 64 * 1024
offset_index.ARTIFACT_OFFSET_MAX_SOURCE_BYTES = %d
lines = [0]
real = reader._ARTIFACT_PAGES.decode
def counted(text):
    lines[0] += 1
    return real(text)
reader._ARTIFACT_PAGES.decode = counted
real_stream = tool_index_stream._decoded_index_value
def streamed(text):
    lines[0] += 1000000
    return real_stream(text)
tool_index_stream._decoded_index_value = streamed
out = []
for ref in ("run:call-target", "run:absent"):
    result = reader.read_tool_output_artifact(reader.ReadToolOutputArtifactRequest(root=sys.argv[1], artifact_ref=ref, run_id="run"))
    out.append([result.get("ok"), result.get("error_code"), result.get("index_state"), lines[0]])
print(json.dumps(out))
""" % _SCALED_CLIFF
    completed = subprocess.run([sys.executable, "-c", script, str(root)], capture_output=True, text=True,
                               timeout=60, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert completed.returncode == 0, completed.stderr
    first, second = json.loads(completed.stdout.strip().splitlines()[-1])
    # 新进程首个请求就由持久页回答：不 initializing、不整读（整读每行记一百万）、只解码命中行。
    assert first[:3] == [True, None, None] and first[3] <= 2, (first, second)
    assert second[:3] == [False, "artifact_not_registered", None] and second[3] == first[3], (first, second)
    assert doc_path.stat().st_mtime_ns == before


def test_append_extends_pages_with_new_bytes_only(tmp_path, scaled, monkeypatch):
    root, index = _owner(tmp_path)
    assert _settled(root, "run:call-target")["ok"] is True
    old = _doc(index)
    monkeypatch.setattr("agent_py_agent.agent.memory_archive.artifact.offset_pages.ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES",
                        4096)
    # 写者见证只保留最近 ARTIFACT_OFFSET_APPEND_WITNESS_LIMIT 段；窗口内的追加由见证链证明为纯追加。
    appends = offset_index.ARTIFACT_OFFSET_APPEND_WITNESS_LIMIT - 8
    for number in range(appends):
        _append_index_with_witness(index, json.loads(_row(900000 + number)))
    appended = index.stat().st_size - old["covered"]
    counts = _counters(monkeypatch)
    result = _read(root, f"run:call-{900000 + appends - 1}")
    assert result["error_code"] == "artifact_not_externalized", result
    new = _doc(index)
    assert new["covered"] == index.stat().st_size and new["runs"][0] == old["runs"][0]
    assert new["runs"][-1]["start"] == old["covered"]
    # 扩页只读新追加的字节（加命中行），不重读整源。
    source_bytes = counts["pread_by_inode"].get(index.stat().st_ino, 0)
    assert source_bytes <= appended + 8 * 4096 + 2 * len(_row(0)), (source_bytes, appended)
    assert counts["lines"] <= appends + 2


# LLM: 繁忙会话的稳态：页建好后由真实写者连续记录 2.5 个见证窗口的工具输出、中间没有任何读取或通道，旧产物的第一次读取
#   就要成功——写者在追加锁内沿自己刚发表的见证链前移页的证明基准，页不会因窗口滚动而失去证明、整份重建；扩页只读新字节。
def test_appends_beyond_the_witness_window_keep_old_artifacts_readable_on_the_first_read(tmp_path, scaled, monkeypatch):
    root, index = _owner(tmp_path)
    assert _settled(root, "run:call-target")["ok"] is True
    reader._ARTIFACT_PAGES.drain()
    old = _doc(index)
    appends = offset_index.ARTIFACT_OFFSET_APPEND_WITNESS_LIMIT * 5 // 2
    for number in range(appends):
        _append_index_with_witness(index, json.loads(_row(900000 + number)))
    appended = index.stat().st_size - old["covered"]
    counts = _counters(monkeypatch)
    first = _read(root, "run:call-target")
    assert first["ok"] is True and "target-body" in first["content"], first
    # 旧产物经页命中，加上直扫不超过直扫上限的新尾部；不整读源。
    assert counts["pread_by_inode"].get(index.stat().st_ino, 0) <= appended + 64 * 1024, (counts, appended)
    reader._ARTIFACT_PAGES.drain()
    new = _doc(index)
    # 后台只为新追加的字节扩页：原有 run 原样保留，没有整份重建。
    assert new["runs"][0] == old["runs"][0] and new["covered"] == index.stat().st_size, (old, new)


@pytest.mark.parametrize("change", ["truncate", "replace"])
def test_truncation_or_replacement_invalidates_pages(tmp_path, scaled, change):
    root, index = _owner(tmp_path)
    assert _settled(root, "run:call-target")["ok"] is True
    old = _doc(index)
    if change == "truncate":
        lines = index.read_bytes().splitlines(keepends=True)
        with open(index, "r+b") as handle:
            handle.truncate(sum(map(len, lines[:_ROWS // 4])))
        assert _settled(root, "run:call-001900")["error_code"] == "artifact_not_registered"
        assert _settled(root, "run:call-000100")["error_code"] == "artifact_not_externalized"
    else:
        replacement = index.with_name("replacement.tmp")
        replacement.write_bytes(b"".join(_row(700000 + i) for i in range(_ROWS)))
        os.replace(replacement, index)
        assert _settled(root, "run:call-700005")["error_code"] == "artifact_not_externalized"
        assert _settled(root, "run:call-000005")["error_code"] == "artifact_not_registered"
    new = _doc(index)
    info = index.stat()
    assert new["source"] == [info.st_dev, info.st_ino] and new["covered"] <= info.st_size
    assert new["runs"][0]["name"] != old["runs"][0]["name"] or new["runs"][0]["digest"] != old["runs"][0]["digest"]


# 函数用途: 构造与真实索引同形的 owner 主索引：每行都指向同一个外置正文，便于读出改写后的新引用。
def _canonical_owner(tmp_path: Path, rows: int = _ROWS) -> tuple[Path, Path]:
    root = tmp_path / "canonical"
    index = root / "blobs" / "tool_outputs" / "index.jsonl"
    index.parent.mkdir(parents=True)
    body = index.with_name("body.json")
    body.write_text('{"kind":"tool_output","content":"sample!"}', encoding="utf-8")
    index.write_bytes(b"".join(_canonical_row(body, f"call-{i:06d}") for i in range(rows)))
    return root, index


# 函数用途: 生成一行指向外置正文的索引记录（紧凑 JSON，同长度引用可原位改写）。
def _canonical_row(body: Path, call: str) -> bytes:
    return (json.dumps({"kind": "tool_output", "scoped_call_id": "run:" + call, "call_id": call, "run_id": "run",
                        "path": str(body), "size_bytes": 7, "tag": "x" * _PAD}, separators=(",", ":")) + "\n").encode()


_COLD_READER = """
import json, sys, time
from agent_py_agent.agent.memory_archive.artifact import reader
reader.ARTIFACT_OFFSET_MIN_BYTES = 64 * 1024
def read(ref):
    deadline = time.monotonic() + 30
    while True:
        out = reader.read_tool_output_artifact(reader.ReadToolOutputArtifactRequest(root=sys.argv[1], artifact_ref=ref, run_id="run"))
        if out.get("index_state") not in ("initializing", "saturated") or time.monotonic() >= deadline:
            return [out.get("ok"), out.get("error_code"), out.get("content")]
        time.sleep(0.02)
print(json.dumps([read(ref) for ref in sys.argv[2:]]))
"""


@pytest.mark.parametrize("append", [False, True])
def test_interior_same_size_correction_is_never_answered_from_old_pages(tmp_path, monkeypatch, append):
    # 只缩小直读门槛（不动 512 MiB 断崖），基线与本实现走同一公开读口；首末页与长度都不变，只改中间一行。
    monkeypatch.setattr(reader, "ARTIFACT_OFFSET_MIN_BYTES", 64 * 1024)
    monkeypatch.setattr(tool_output_externalizer, "ARTIFACT_OFFSET_MIN_BYTES", 64 * 1024)
    root, index = _canonical_owner(tmp_path)
    assert _settled(root, "run:call-001000")["ok"] is True
    before = index.stat()
    width = len(_canonical_row(index.with_name("body.json"), "call-000000"))
    with open(index, "r+b") as handle:
        handle.seek(width * 1000)
        record = handle.read(width)
        changed = record.replace(b"call-001000", b"case-001000")
        assert len(changed) == len(record) and changed != record
        handle.seek(width * 1000)
        handle.write(changed)
    after = index.stat()
    assert (after.st_ino, after.st_size) == (before.st_ino, before.st_size)
    assert width * 1000 > 4096 and width * 1001 < after.st_size - 4096
    if append:
        _append_index_with_witness(index, json.loads(_canonical_row(index.with_name("body.json"), "call-appended")))
    completed = subprocess.run(
        [sys.executable, "-c", _COLD_READER, str(root), "run:case-001000", "run:case-001000", "run:call-001000",
         "run:call-001001"],
        capture_output=True, text=True, timeout=120, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert completed.returncode == 0, completed.stderr
    corrected, again, old, neighbour = json.loads(completed.stdout.strip().splitlines()[-1])
    # 冷进程不得用旧页把已存在的新引用答成“未登记”；旧引用确已不存在，相邻引用照常命中。
    assert corrected == [True, None, "sample!"] and again == corrected, (corrected, again)
    assert old[:2] == [False, "artifact_not_registered"], old
    assert neighbour == [True, None, "sample!"], neighbour


def test_tampered_page_is_refused_and_rebuilt(tmp_path, scaled):
    root, index = _owner(tmp_path)
    assert _settled(root, "run:call-target")["ok"] is True
    run = _doc(index)["runs"][0]
    path = index.parent / run["name"]
    data = bytearray(path.read_bytes())
    refs_at = 64 + ((1 << run["bits"]) + 1) * 16
    data[refs_at:refs_at + run["refs"] * 8] = bytes(run["refs"] * 8)
    path.write_bytes(bytes(data))
    first = _read(root, "run:call-target")
    # 失败关闭：坏页既不能给出错误记录，也不能把已登记的引用报成不存在。
    assert first["ok"] is False and first.get("index_state") == "initializing", first
    assert _settled(root, "run:call-target")["ok"] is True
    rebuilt = _doc(index)["runs"][0]
    assert (index.parent / rebuilt["name"]).read_bytes() != bytes(data)


# 函数用途: 写 owner 封存段清单与若干封存段（每段都超过直扫上限）。
def _sealed_owner(tmp_path: Path, segments: int = 3, rows: int = 600) -> tuple[object, Path, list[Path]]:
    home = ensure_my_agent_home(tmp_path / "home")
    owner = home.owner_home_dir
    directory = owner / "blobs" / "tool_outputs"
    directory.mkdir(parents=True, exist_ok=True)
    entries, paths = [], []
    for seq in range(1, segments + 1):
        name = f"index.sealed-20260101-20260131-{seq:06d}.jsonl"
        data = b"".join(_row(seq * 100000 + k) for k in range(rows))
        (directory / name).write_bytes(data)
        paths.append(directory / name)
        entries.append({"name": name, "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data),
                        "rows": rows, "first_day": "2026-01-01", "last_day": "2026-01-31"})
    (directory / "index.jsonl").write_bytes(b"".join(_row(900000 + k) for k in range(20)))
    (directory / "index.sealed.manifest").write_text(json.dumps(
        {"version": 1, "segments": entries, "next_seq": segments + 1, "compacted_bytes": 0}))
    return home, owner, paths


def test_lane_prebuilds_segment_pages_and_implicit_miss_reads_no_segment_bodies(tmp_path, monkeypatch):
    from agent_py_agent.agent.memory_archive.artifact import offset_pages

    home, owner, segments = _sealed_owner(tmp_path)
    slices = []
    for _ in range(10):
        request = StorageLaneRequest("tool_outputs", home, time.time(), {}, StorageLaneBudget(None, None, None),
                                     False, False, None, None)
        budget = request.budget.capped(items=STORAGE_LANE_SLICE_ENTRIES, size=segments[0].stat().st_size,
                                       ms=STORAGE_LANE_SLICE_MS)
        report = offset_pages.maintain_tool_output_offset_pages(request, budget)
        slices.append(report)
        if not report["pending"]:
            break
    # 维护预算内逐片推进：字节预算只够一个段时每片只建一个段，最后一片完成。
    assert [item["items"] for item in slices] == [1, 1, 1] and not slices[-1]["errors"], slices
    assert max(item["bytes"] for item in slices) <= max(STORAGE_LANE_SLICE_BYTES, segments[0].stat().st_size)
    counts = _counters(monkeypatch)
    absent = _read(owner, "run:absent")
    assert absent["error_code"] == "artifact_not_registered", absent
    segment_inodes = {path.stat().st_ino for path in segments}
    body_bytes = sum(counts["pread_by_inode"].get(inode, 0) for inode in segment_inodes)
    # 隐式未命中只读各段的页（桶），不读任何段正文；只有 20 行的小主索引整读。
    assert body_bytes == 0 and counts["lines"] == 20, counts
    _reset(counts)
    hit = _read(owner, "run:call-200005")
    assert hit["error_code"] == "artifact_not_externalized", hit
    assert counts["lines"] <= 20 + 2 and sum(counts["pread_by_inode"].get(inode, 0) for inode in segment_inodes) <= 4096


# 函数用途: 记录经目录 FD 打开的源叶（封存段与主索引），不计派生页、清单、见证与目录。
def _leaf_opens(monkeypatch) -> list[str]:
    opened: list[str] = []
    real_open = os.open

    def counting(path, flags, mode=0o777, *, dir_fd=None):
        if dir_fd is not None and (str(path).startswith("index.sealed-") or path == "index.jsonl"):
            opened.append(str(path))
        return real_open(path, flags, mode, dir_fd=dir_fd)
    monkeypatch.setattr(os, "open", counting)
    return opened


# 函数用途: 以给定条目预算跑一片 tool_outputs 通道偏移页预建。
def _lane_slice(home, items: int) -> dict:
    from agent_py_agent.agent.memory_archive.artifact import offset_pages

    request = StorageLaneRequest("tool_outputs", home, time.time(), {}, StorageLaneBudget(None, None, None),
                                 False, False, None, None)
    return offset_pages.maintain_tool_output_offset_pages(
        request, request.budget.capped(items=items, size=STORAGE_LANE_SLICE_BYTES, ms=60_000))


def test_lane_charges_each_source_inspection_resumes_and_idle_slices_open_no_leaf(tmp_path, monkeypatch):
    from agent_py_agent.agent.memory_archive.artifact import offset_pages

    # 缩小直扫上限，让 12 个小封存段与小主索引都需要页（同一代码路径）。
    monkeypatch.setattr(offset_pages, "ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES", 4096)
    home, owner, segments = _sealed_owner(tmp_path, segments=12, rows=10)
    opened = _leaf_opens(monkeypatch)
    slices = []
    for _ in range(10):
        opened.clear()
        report = _lane_slice(home, 5)
        slices.append((report["items"], len(opened), report["pending"]))
        if not report["pending"]:
            break
    # 每检查一个源都计入条目预算（每片至多打开 5 个叶），游标续扫：12 段 + 主索引 = 13 个单元，3 片完成。
    assert slices == [(5, 5, True), (5, 5, True), (3, 3, False)], slices
    assert all((path.parent / f".{path.name}.offsets-v1").exists() for path in segments)
    for _ in range(3):
        opened.clear()
        report = _lane_slice(home, 5)
        # 目录未变的空闲片：不打开任何源叶，不报告待续。
        assert (report["items"], opened, report["pending"]) == (0, [], False), (report, opened)
    _append_index_with_witness(owner / "blobs" / "tool_outputs" / "index.jsonl", json.loads(_row(990000)))
    opened.clear()
    report = _lane_slice(home, 5)
    # 只有主索引变了：只检查主索引，不重扫封存段。
    assert opened == ["index.jsonl"] and report["items"] == 1 and not report["pending"], (report, opened)


def test_segment_retirement_removes_its_pages_and_survivors_stay_readable(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from agent_py_agent.agent.memory_archive import tool_output_index_segments
    from agent_py_agent.agent.memory_archive.artifact import offset_pages

    monkeypatch.setattr(offset_pages, "ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES", 4096)
    home, owner, (retired, kept) = _sealed_owner(tmp_path, segments=2, rows=10)
    directory = owner / "blobs" / "tool_outputs"
    manifest = json.loads((directory / "index.sealed.manifest").read_text())
    manifest["segments"][1]["first_day"] = manifest["segments"][1]["last_day"] = "2026-11-30"
    (directory / "index.sealed.manifest").write_text(json.dumps(manifest))
    while _lane_slice(home, STORAGE_LANE_SLICE_ENTRIES)["pending"]:
        pass

    def derived(path):
        return sorted(item.name for item in directory.iterdir() if item.name.startswith(f".{path.name}.offsets-v1"))

    assert any(name.endswith(".run") for name in derived(retired))
    kept_before = derived(kept)
    assert any(name.endswith(".run") for name in kept_before)
    policy = json.loads(home.owner_retention_json.read_text())
    policy["audit_days"] = 30
    home.owner_retention_json.write_text(json.dumps(policy))
    request = StorageLaneRequest("tool_outputs", home, datetime(2026, 12, 2, tzinfo=timezone.utc).timestamp(), {},
                                 StorageLaneBudget(None, None, None), False, False, None, None)
    for _ in range(10):
        report = tool_output_index_segments.maintain_tool_output_index(
            request, days=30, audit_days=30,
            budget=request.budget.capped(items=STORAGE_LANE_SLICE_ENTRIES, size=STORAGE_LANE_SLICE_BYTES, ms=60_000))
        if not report["pending"]:
            break
    assert report["deleted_items"] == 1 and not report["errors"], report
    assert not retired.exists() and kept.exists()
    # 退休段的清单与 run 同趟删除，只留锁叶（可能有等待者，不删）；保留段的页不动。
    assert derived(retired) == [f".{retired.name}.offsets-v1.lock"], derived(retired)
    assert derived(kept) == kept_before
    assert _read(owner, "run:call-200005")["error_code"] == "artifact_not_externalized"
    script = """
import json, sys
from agent_py_agent.agent.memory_archive.artifact import reader
out = []
for ref in sys.argv[2:]:
    result = reader.read_tool_output_artifact(reader.ReadToolOutputArtifactRequest(root=sys.argv[1], artifact_ref=ref, run_id="run"))
    out.append(result.get("error_code"))
print(json.dumps(out))
"""
    completed = subprocess.run(
        [sys.executable, "-c", script, str(owner), "run:call-200005", "run:call-900005", "run:call-100005"],
        capture_output=True, text=True, timeout=60, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert completed.returncode == 0, completed.stderr
    # 重启后：保留段与主索引的已登记行照常找到（无正文），已退休段的行确已不存在。
    assert json.loads(completed.stdout.strip().splitlines()[-1]) == [
        "artifact_not_externalized", "artifact_not_externalized", "artifact_not_registered"]


# LLM: 一次查找触发的后台构建有节奏地推进到覆盖当前长度：每个单元都在构建池线程里、受一片的字节额度约束，相邻单元之间
#   至少让出一片时长（不在前台活动旁不间断地整源构建），也不会只建一个单元就停；前台内存余量吃紧时只建一个单元。
@pytest.mark.parametrize("headroom_low", [False, True])
def test_first_lookup_builds_paced_slice_units_until_covered(tmp_path, monkeypatch, headroom_low):
    from agent_py_agent.agent.common import memory_headroom
    from agent_py_agent.agent.memory_archive.artifact import offset_pages

    monkeypatch.setattr(reader, "ARTIFACT_OFFSET_MIN_BYTES", 64 * 1024)
    # 一片的字节额度按比例缩小（时间额度不变），夹具是它的 10 倍以上。
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_BYTES", 128 * 1024)
    monkeypatch.setattr(memory_headroom, "foreground_memory_headroom_low", lambda: headroom_low)
    home = ensure_my_agent_home(tmp_path / "home")
    owner = home.owner_home_dir
    index = owner / "blobs" / "tool_outputs" / "index.jsonl"
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_bytes(b"".join(_row(i) for i in range(_ROWS)))
    calls = []
    real = offset_pages._extend_locked

    def observed(*args):
        started = time.monotonic()
        result = real(*args)
        calls.append((threading.current_thread().name, args[6], result[0], started, time.monotonic()))
        return result
    monkeypatch.setattr(offset_pages, "_extend_locked", observed)
    assert _read(owner, "run:call-000500")["index_state"] == "initializing"
    reader._ARTIFACT_PAGES.drain()
    assert all(name.startswith("artifact-offset-pages") and budget == 128 * 1024 and 0 < read <= 128 * 1024
               for name, budget, read, _, _ in calls), calls
    if headroom_low:
        # 前台内存吃紧：只建一个单元，其余留给 owner 通道或下一次查找。
        assert len(calls) == 1 and _doc(index)["covered"] < index.stat().st_size // 10, calls
        return
    # 一次查找之后后台逐单元建到覆盖当前长度，相邻单元之间至少让出一片时长（占空比不超过一半）。
    assert len(calls) >= index.stat().st_size // (128 * 1024) and _doc(index)["covered"] == index.stat().st_size
    gaps = [later[3] - earlier[4] for earlier, later in zip(calls, calls[1:])]
    assert min(gaps) >= STORAGE_LANE_SLICE_MS / 1000 * 0.9, gaps
    counts = _counters(monkeypatch)
    assert _read(owner, "run:call-000500")["error_code"] == "artifact_not_externalized"
    assert _read(owner, "run:absent")["error_code"] == "artifact_not_registered"
    # 命中只解码命中行，真未命中不解码任何行。
    assert counts["lines"] <= 1, counts


def test_lane_receipt_cursor_tracks_published_units_and_a_restart_resumes(tmp_path, monkeypatch):
    from agent_py_agent.agent.memory_archive import tool_output_retention
    from agent_py_agent.agent.memory_archive.artifact import offset_pages

    # 按比例缩小：直扫上限 4 KiB（小封存段也需要页），一片 2 个条目、256 KiB；主索引要多片才建完。
    monkeypatch.setattr(reader, "ARTIFACT_OFFSET_MIN_BYTES", 64 * 1024)
    monkeypatch.setattr(offset_pages, "ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES", 4096)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_ENTRIES", 2)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_BYTES", 256 * 1024)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 60_000)
    home, owner, segments = _sealed_owner(tmp_path, segments=4, rows=10)
    index = owner / "blobs" / "tool_outputs" / "index.jsonl"
    index.write_bytes(b"".join(_row(i) for i in range(_ROWS)))
    cursor: dict = {}

    def beat() -> dict:
        nonlocal cursor
        request = StorageLaneRequest("tool_outputs", home, time.time(), dict(cursor),
                                     StorageLaneBudget(None, None, None), False, False, None, None)
        receipt = {"cursor": dict(cursor), "complete": True, "items": 0, "bytes": 0}
        tool_output_retention._with_offset_pages(request, receipt)
        storage_lanes.validate_lane_receipt(receipt)
        cursor = receipt["cursor"]
        return receipt

    trail = []
    for _ in range(3):
        receipt = beat()
        assert receipt["deferred_reason"] == "tool_output_offset_pages" and receipt["complete"] is False
        trail.append(cursor["offset_pages"])
    # 每片都发布了覆盖：游标逐片前进（两个段、两个段、主索引的第一个单元）。
    assert [item["leaf"] for item in trail] == [segments[1].name, segments[3].name, "index.jsonl"], trail
    assert trail[2]["covered"] == _doc(index)["covered"] < index.stat().st_size
    # 模拟重启：新进程没有进程内进度，按游标续扫，只检查主索引，不重扫已完成的封存段。
    fresh = offset_pages.ArtifactOffsetPages(reader._INDEX_LITERAL_FIELDS, offset_index.tolerant_json,
                                             scope_fields=("conversation_request_id", "request_id", "run_id", "task_id"))
    monkeypatch.setattr(reader, "_ARTIFACT_PAGES", fresh)
    opened = _leaf_opens(monkeypatch)
    before = trail[2]["covered"]
    beat()
    assert opened == ["index.jsonl"] and cursor["offset_pages"]["covered"] > before, (opened, cursor)
    # 建到一半时已登记的引用不会被答成“未登记”。
    assert _read(owner, "run:call-001900")["error_code"] != "artifact_not_registered"
    for _ in range(20):
        if beat()["complete"]:
            break
    # 全部完成：进度条目删除；之后的空转片游标不变。
    assert "offset_pages" not in cursor
    settled = dict(cursor)
    opened.clear()
    assert beat()["complete"] is True and cursor == settled and opened == []


# LLM: 压缩器先写段叶、后发布封存清单。第一片在只列一个段的清单代次下把游标推进到主索引；之后清单长出两个新段
#   （或游标是 0cf01ed 的旧格式、或清单不变而主索引换了 inode），再“重启”。续扫位置要按清单代次与源身份校验，
#   不匹配就从第一个封存段起逐个检查；通道只有在清单列出的段都建好页后才报告完成，隐式未命中不读任何段正文。
@pytest.mark.parametrize("change", ["grown", "legacy", "replaced"])
def test_restart_after_the_catalog_grows_never_completes_without_segment_coverage(tmp_path, monkeypatch, change):
    from agent_py_agent.agent.memory_archive import tool_output_retention
    from agent_py_agent.agent.memory_archive.artifact import offset_pages

    monkeypatch.setattr(reader, "ARTIFACT_OFFSET_MIN_BYTES", 64 * 1024)
    monkeypatch.setattr(offset_pages, "ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES", 4096)
    # 读取同比例缩小直扫上限，最后的隐式未命中才真正走段的页（否则小段整读，pread 计数看不到）。
    monkeypatch.setattr(reader, "ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES", 4096)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_ENTRIES", 2)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_BYTES", 256 * 1024)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 60_000)
    home, owner, segments = _sealed_owner(tmp_path, segments=3, rows=10)
    directory = owner / "blobs" / "tool_outputs"
    manifest = directory / "index.sealed.manifest"
    grown = manifest.read_text()
    first = json.loads(grown)
    first["segments"] = first["segments"][:1]
    manifest.write_text(json.dumps(first))
    index = directory / "index.jsonl"
    index.write_bytes(b"".join(_row(i) for i in range(_ROWS)))
    cursor: dict = {}

    def beat() -> dict:
        nonlocal cursor
        request = StorageLaneRequest("tool_outputs", home, time.time(), dict(cursor),
                                     StorageLaneBudget(None, None, None), False, False, None, None)
        receipt = {"cursor": dict(cursor), "complete": True, "items": 0, "bytes": 0}
        tool_output_retention._with_offset_pages(request, receipt)
        storage_lanes.validate_lane_receipt(receipt)
        cursor = receipt["cursor"]
        return receipt

    assert beat()["complete"] is False and cursor["offset_pages"]["leaf"] == "index.jsonl", cursor
    if change == "replaced":
        replacement = directory / "index.jsonl.replacement"
        replacement.write_bytes(index.read_bytes())
        os.replace(replacement, index)
    else:
        manifest.write_text(grown)
        if change == "legacy":
            # 0cf01ed 写出的游标没有清单代次：照常读入，按不匹配处理，不报错。
            cursor["offset_pages"].pop("catalog", None)
    fresh = offset_pages.ArtifactOffsetPages(reader._INDEX_LITERAL_FIELDS, offset_index.tolerant_json,
                                             scope_fields=("conversation_request_id", "request_id", "run_id", "task_id"))
    monkeypatch.setattr(reader, "_ARTIFACT_PAGES", fresh)
    opened = _leaf_opens(monkeypatch)
    for _ in range(30):
        if beat()["complete"]:
            break
    listed = [directory / item["name"] for item in json.loads(manifest.read_text())["segments"]]
    covered = [_doc(path)["covered"] if (directory / f".{path.name}.offsets-v1").exists() else 0 for path in listed]
    # 完成时清单列出的每个段都有完整页，进度条目已删除；重启后的第一片从第一个封存段起重新检查。
    assert covered == [path.stat().st_size for path in listed] and "offset_pages" not in cursor, (covered, cursor)
    assert opened and opened[0] == segments[0].name, opened
    counts = _counters(monkeypatch)
    assert _read(owner, "run:absent")["error_code"] == "artifact_not_registered"
    assert counts["handle"] == 0 and sum(counts["pread_by_inode"].get(path.stat().st_ino, 0)
                                         for path in listed) == 0, counts


# LLM: 查找遇到坏页会失败关闭地丢掉那份页。通道游标越过第一个封存段之后，公开读取在它的坏 run 上丢页；后台构建队列
#   已满（读取与构建池都不会重建它，只剩通道）。不论丢页发生在两片之间、一片执行期间，还是随后进程重启，通道第一次
#   报告完成时每个段都必须有完整页（同一趟重新建好被丢的段），隐式未命中不读任何段正文。
@pytest.mark.parametrize("when", ["between", "during", "restart"])
def test_lane_never_completes_over_a_segment_whose_pages_were_discarded_behind_the_cursor(tmp_path, monkeypatch, when):
    from agent_py_agent.agent.memory_archive import tool_output_retention
    from agent_py_agent.agent.memory_archive.artifact import offset_pages

    # 读取与通道同比例缩小直扫上限（小封存段也走页）。
    monkeypatch.setattr(offset_pages, "ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES", 4096)
    monkeypatch.setattr(reader, "ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES", 4096)
    monkeypatch.setattr(offset_pages, "ARTIFACT_OFFSET_BUILD_QUEUE", 0)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_ENTRIES", 2)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_BYTES", 256 * 1024)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 60_000)
    home, owner, segments = _sealed_owner(tmp_path, segments=4, rows=10)
    directory = owner / "blobs" / "tool_outputs"

    def fresh() -> None:
        monkeypatch.setattr(reader, "_ARTIFACT_PAGES", offset_pages.ArtifactOffsetPages(
            reader._INDEX_LITERAL_FIELDS, offset_index.tolerant_json,
            scope_fields=("conversation_request_id", "request_id", "run_id", "task_id")))

    fresh()
    cursor: dict = {}

    def beat() -> dict:
        nonlocal cursor
        request = StorageLaneRequest("tool_outputs", home, time.time(), dict(cursor),
                                     StorageLaneBudget(None, None, None), False, False, None, None)
        receipt = {"cursor": dict(cursor), "complete": True, "items": 0, "bytes": 0}
        tool_output_retention._with_offset_pages(request, receipt)
        storage_lanes.validate_lane_receipt(receipt)
        cursor = receipt["cursor"]
        return receipt

    def discard_first_segment() -> None:
        (directory / _doc(segments[0])["runs"][0]["name"]).write_bytes(b"")
        assert _read(owner, "run:call-100005")["error_code"] == "artifact_not_externalized"
        assert not (directory / f".{segments[0].name}.offsets-v1").exists()

    assert beat()["complete"] is False and cursor["offset_pages"]["leaf"] == segments[1].name, cursor
    if when == "during":
        real, fired = offset_pages._prebuild_one, []

        def prebuild(request, pages, lane_directory, root, leaf, *rest):
            if leaf == segments[2].name and not fired:
                fired.append(leaf)
                discard_first_segment()
            return real(request, pages, lane_directory, root, leaf, *rest)
        monkeypatch.setattr(offset_pages, "_prebuild_one", prebuild)
    else:
        discard_first_segment()
        if when == "restart":
            fresh()
    for _ in range(10):
        if beat()["complete"]:
            break
    assert when != "during" or fired
    covered = [_doc(path)["covered"] if (directory / f".{path.name}.offsets-v1").exists() else 0 for path in segments]
    assert covered == [path.stat().st_size for path in segments] and "offset_pages" not in cursor, (covered, cursor)
    counts = _counters(monkeypatch)
    assert _read(owner, "run:absent")["error_code"] == "artifact_not_registered"
    # 只读页：不整读任何源（索引 FD 读 0 字节），也不 pread 任何段正文。
    assert counts["handle"] == 0 and sum(counts["pread_by_inode"].get(path.stat().st_ino, 0)
                                         for path in segments) == 0, counts


def test_rollback_reader_still_reads_index_with_pages_present(tmp_path, scaled):
    if not (_ROLLBACK_SRC / "agent_py_agent").is_dir():
        pytest.skip("bcbda47d8 source export not available")
    root, index = _owner(tmp_path)
    assert _settled(root, "run:call-target")["ok"] is True
    assert any(item.name.endswith(".run") for item in index.parent.iterdir())
    script = """
import json, sys
import agent_py_agent
from agent_py_agent.agent.memory_archive.artifact import reader
out = [agent_py_agent.__file__]
for ref in ("run:call-target", "run:absent", "run:dup"):
    result = reader.read_tool_output_artifact(reader.ReadToolOutputArtifactRequest(root=sys.argv[1], artifact_ref=ref, run_id="run"))
    out.append([result.get("ok"), result.get("error_code"), "target-body" in str(result.get("content") or "")])
print(json.dumps(out))
"""
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    completed = subprocess.run([sys.executable, "-c", script, str(root)], capture_output=True, text=True, timeout=120,
                               env={**env, "PYTHONPATH": str(_ROLLBACK_SRC), "PYTHONDONTWRITEBYTECODE": "1"},
                               cwd=str(tmp_path))
    assert completed.returncode == 0, completed.stderr
    out = json.loads(completed.stdout.strip().splitlines()[-1])
    assert out[0].startswith(str(_ROLLBACK_SRC)), out[0]
    assert out[1] == [True, None, True] and out[2][:2] == [False, "artifact_not_registered"], out
    assert out[3][1] == "artifact_not_externalized", out
