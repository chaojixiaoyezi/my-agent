"""用合成的本机和飞书索引核对策展读取量、文件顺序与偏移页的失效边界。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import threading
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.common.tool_output_paths import (
    TOOL_OUTPUT_SEALED_MANIFEST_NAME,
    tool_output_root,
)
from agent_py_agent.agent.memory_archive import control_plane, tool_output_externalizer
from agent_py_agent.agent.memory_archive.artifact import offset_index, offset_pages, reader
from agent_py_agent.agent.user_space import storage_lanes
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home


# 函数用途: 两个渠道均使用项目实际的用户根解析，计量主测试保留默认的后台分片额度。
@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_hist_index")],
                ids=["tui", "feishu"])
def owner(request):
    try:
        yield request.param
    finally:
        reader._ARTIFACT_PAGES.drain()


# 函数用途: 故障测试固定一次发布，避免造坏页与后台下一片交错。
@pytest.fixture
def whole_unit(monkeypatch):
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_BYTES", 1 << 30)
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 60_000)


# 函数用途: 分开计量主索引、封存段的实际读和所有页的定位读，包含旧读取器的缓冲填充。
@contextmanager
def _reads(monkeypatch, paths):
    counts = Counter()
    caller = threading.get_ident()
    inodes = {path.stat().st_ino: path.name for path in paths}
    original_open, original_pread, original_read = Path.open, os.pread, os.read

    # 函数用途: 记下实际返回的字节数和读取次数。
    def record(fd, size):
        if threading.get_ident() != caller:
            return
        name = inodes.get(os.fstat(fd).st_ino, "pages")
        counts[name, "reads"] += 1
        counts[name, "bytes"] += size
        counts["reads"] += 1
        counts["bytes"] += size

    class Raw(io.FileIO):
        # 函数用途: 对顺序流按底层缓冲填充次数计费，不把每行都算成一次系统调用。
        def readinto(self, buffer):
            size = super().readinto(buffer)
            record(self.fileno(), size)
            return size

    # 函数用途: 同时识别旧路径的文件名和安全打开后的整数描述符。
    def opened(path, mode="r", buffering=-1, encoding=None, errors=None, newline=None):
        if mode == "rb" and (path.path if isinstance(path, int) else path) in paths:
            return io.BufferedReader(Raw(path, "rb"), buffer_size=128 * 1024)
        return original_open(path, mode, buffering, encoding, errors, newline)

    # 函数用途: 计量偏移页表和命中原行的定位读。
    def pread(fd, size, offset):
        data = original_pread(fd, size, offset)
        record(fd, len(data))
        return data

    # 函数用途: 把页清单的顺序读也算进去。
    def read(fd, size):
        data = original_read(fd, size)
        record(fd, len(data))
        return data

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", opened)
        patch.setattr(os, "pread", pread)
        patch.setattr(os, "read", read)
        yield counts


# 函数用途: 索引两端放固定命中，中间放不同运行的历史，含跨字段碰撞、嵌套、坏行和重复行。
def _write(path, count, label):
    path.parent.mkdir(parents=True, exist_ok=True)
    prefix = [
        {"run_id": "run-a", "call_id": label + "-first", "task_id": "run-b"},
        {"run_id": "other", "call_id": "run-a", "scope": {"run_id": "run-b"}},
        {"scope": {"run_id": "run-b"}, "call_id": label + "-nested"},
        {"call_id": label + "-unbound"},
    ]
    tail = [
        {"run_id": "run-b", "call_id": label + "-last"},
        {"run_id": "run-a", "call_id": label + "-last"},
        {"run_id": "run-a", "call_id": label + "-last"},
    ]
    with path.open("wb") as handle:
        for row in prefix:
            handle.write(json.dumps(row).encode() + b"\r\n")
        handle.write(b'{"run_id":"run-a",broken}\n[]\n')
        for number in range(count - len(prefix) - len(tail) - 2):
            handle.write(b'{"run_id":"old-%06d","call_id":"call-%06d","tool":"read_file"}\n' % (number, number))
        for row in tail:
            handle.write(json.dumps(row).encode() + b"\n")
    return {"run-a": [prefix[0], *tail[1:]], "run-b": [prefix[2], tail[0]], "absent": []}


# 函数用途: 经现有后台入口预建，等待发布后再换读者，排除进程内热状态。
def _build(root, paths):
    for path in paths:
        source = reader._ArtifactIndexSource(root, path, path.relative_to(root).parts)
        reader._ARTIFACT_PAGES.schedule(source, path.stat())
    reader._ARTIFACT_PAGES.drain()
    for path in paths:
        doc = json.loads(path.with_name(offset_pages.pages_doc_name(path.name)).read_bytes())
        assert doc["covered"] == path.stat().st_size


# 函数用途: 在两种规模下同时核对主索引与封存段命中、未命中及跨文件截断顺序。
def test_run_lookup_cost(tmp_path, owner, monkeypatch, capsys):
    samples = []
    for count in (5_000, 50_000):
        root = resolve_owner_home(tmp_path / str(count), owner).home_dir
        directory = tool_output_root(root)
        sealed = directory / "index.sealed-20260101-20260102-000001.jsonl"
        main = directory / "index.jsonl"
        old, new = _write(sealed, count, "old"), _write(main, count, "new")
        digest = hashlib.sha256(sealed.read_bytes()).hexdigest()
        (directory / TOOL_OUTPUT_SEALED_MANIFEST_NAME).write_text(json.dumps({
            "version": 1, "segments": [{"name": sealed.name, "sha256": digest}],
        }))
        _build(root, (sealed, main))
        fresh = offset_pages.ArtifactOffsetPages(reader._INDEX_LITERAL_FIELDS, offset_index.tolerant_json,
                                                 scope_fields=reader._ARTIFACT_PAGES.scope_fields)
        with monkeypatch.context() as patch, fresh._pool:
            patch.setattr(reader, "_ARTIFACT_PAGES", fresh)
            for limit in (0, 1, 4):
                with _reads(monkeypatch, (sealed, main)) as costs:
                    result = control_plane.query_tool_output_refs_for_runs(
                        root, run_ids=("run-b", "run-a", "absent", "run-a"), limit_per_run=limit,
                        tasks=() if limit else None,
                    )
                expected = {key: (old[key] + new[key])[:limit or None] for key in old}
                assert result == {"ok": True, "tool_outputs_by_run": expected}
                if limit == 0:
                    samples.append(costs)
                    with capsys.disabled():
                        print(owner.provider, count, dict(costs))
    small, large = samples
    for name in (sealed.name, main.name):
        assert 0 < large[name, "bytes"] < offset_index.ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES
        assert abs(small[name, "reads"] - large[name, "reads"]) <= 5
    assert abs(small["reads"] - large["reads"]) <= 5
    assert abs(small["bytes"] - large["bytes"]) <= offset_index.ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES


# 函数用途: 只触发一次前台查询，验证整个返回值，并等它自己排入的后台任务结束。
def _query(root, path, expected, monkeypatch):
    with _reads(monkeypatch, (path,)) as cost:
        result = control_plane.query_tool_output_refs_for_runs(root, run_ids=tuple(expected), limit_per_run=0)
    reader._ARTIFACT_PAGES.drain()
    assert result == {"ok": True, "tool_outputs_by_run": expected}
    return cost


# 函数用途: 确认失效当轮整读，且无需下一次请求推动建页就能恢复点查。
def _recover(root, path, expected, monkeypatch):
    first = _query(root, path, expected, monkeypatch)
    assert first[path.name, "bytes"] >= path.stat().st_size
    doc = json.loads(path.with_name(offset_pages.pages_doc_name(path.name)).read_bytes())
    assert doc["generation"] == list(offset_index.index_generation(path.stat()))
    assert doc["covered"] == path.stat().st_size
    after = _query(root, path, expected, monkeypatch)
    assert 0 < after[path.name, "bytes"] < offset_index.ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES
    return after["reads"]


# 函数用途: 覆盖缺清单、丢失页文件、坏页头和损坏清单，封存段同样需要主动补建。
@pytest.mark.usefixtures("whole_unit")
@pytest.mark.parametrize("leaf", ["index.jsonl", "index.sealed-20260101-20260102-000001.jsonl"])
def test_missing_and_broken_pages(tmp_path, owner, monkeypatch, leaf):
    costs = []
    for count in (5_000, 50_000):
        root = resolve_owner_home(tmp_path / str(count), owner).home_dir
        path = tool_output_root(root) / leaf
        expected = _write(path, count, "repair")
        if leaf != "index.jsonl":
            path.with_name(TOOL_OUTPUT_SEALED_MANIFEST_NAME).write_text(json.dumps({
                "version": 1, "segments": [{"name": leaf, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}],
            }))
        doc = path.with_name(offset_pages.pages_doc_name(leaf))
        _recover(root, path, expected, monkeypatch)
        path.with_name(json.loads(doc.read_bytes())["runs"][0]["name"]).unlink()
        _recover(root, path, expected, monkeypatch)
        run = path.with_name(json.loads(doc.read_bytes())["runs"][0]["name"])
        with run.open("r+b") as handle:
            handle.write(b"broken")
        _recover(root, path, expected, monkeypatch)
        doc.write_bytes(b"{")
        costs.append(_recover(root, path, expected, monkeypatch))
    assert abs(costs[0] - costs[1]) <= 5


# 函数用途: 有见证只读一次小尾部，超额尾部、无见证写入、替换与截断立即重核。
@pytest.mark.usefixtures("whole_unit")
def test_append_replace_and_truncate(tmp_path, owner, monkeypatch):
    monkeypatch.setattr(tool_output_externalizer, "ARTIFACT_OFFSET_MIN_BYTES", 64 * 1024)
    costs = []
    for count in (5_000, 50_000):
        root = resolve_owner_home(tmp_path / str(count), owner).home_dir
        path = tool_output_root(root) / "index.jsonl"
        expected = _write(path, count, "before")
        _build(root, [path])
        before = _query(root, path, expected, monkeypatch)
        original = path.stat().st_size
        late = {"scope": {"run_id": "run-b"}, "call_id": "later"}
        tool_output_externalizer._append_index_with_witness(path, late)
        expected["run-b"].append(late)
        after = _query(root, path, expected, monkeypatch)
        assert after[path.name, "bytes"] - before[path.name, "bytes"] == path.stat().st_size - original
        costs.append(after["reads"])
        tool_output_externalizer._append_index_with_witness(path, {
            "run_id": "other", "padding": "x" * offset_index.ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES,
        })
        tool_output_externalizer._append_index_with_witness(path, late)
        expected["run-b"].append(late)
        _recover(root, path, expected, monkeypatch)
        subprocess.run([sys.executable, "-I", "-c",
                        "import sys\nwith open(sys.argv[1], 'a') as f: print(sys.argv[2], file=f)",
                        str(path), json.dumps(late)], check=True, timeout=30)
        expected["run-b"].append(late)
        _recover(root, path, expected, monkeypatch)
        replacement = path.with_name("new.jsonl")
        expected = _write(replacement, count, "after")
        replacement.replace(path)
        _recover(root, path, expected, monkeypatch)
        with path.open("r+b") as handle:
            handle.truncate(handle.seek(-sum(len(json.dumps(row)) + 1 for row in expected["run-a"][1:]), os.SEEK_END))
        del expected["run-a"][1:]
        _recover(root, path, expected, monkeypatch)
    assert abs(costs[0] - costs[1]) <= 5


# 函数用途: 以原有编码器和旧顶层字段集生成 1208 的清单与页，不借用新版嵌套规则。
def _old_projection(path):
    info = path.stat()
    doc = offset_pages._fresh_doc(path.name, info, "", 1)
    name = offset_pages.pages_doc_name(path.name)
    with path.open("rb") as handle:
        build = offset_pages._scan_run(handle.fileno(), 0, info.st_size, info.st_size, offset_index.tolerant_json,
                                       reader._ARTIFACT_OFFSETS._references, None)
    meta, chunks = offset_pages._encode_run(build, name + ".1.run")
    doc.update(generation=list(offset_index.index_generation(info)), runs=[meta], covered=build.end, next_seq=2)
    path.with_name(meta["name"]).write_bytes(b"".join(chunks))
    path.with_name(name).write_bytes(offset_pages._doc_bytes(doc))


# 函数用途: 回滚写者留下的页缺少嵌套键，不能因同个运行已有顶层命中就漏收它。
@pytest.mark.usefixtures("whole_unit")
def test_old_projection_requires_complete_scope(tmp_path, owner, monkeypatch):
    costs = []
    for count in (5_000, 50_000):
        root = resolve_owner_home(tmp_path / str(count), owner).home_dir
        path = tool_output_root(root) / "index.jsonl"
        expected = _write(path, count, "rollback")
        _old_projection(path)
        costs.append(_recover(root, path, expected, monkeypatch))
    assert abs(costs[0] - costs[1]) <= 5


# 函数用途: 冻结起点的物理行、严格解码、顶层优先及按运行截断规则，逐行对照快读结果。
def _original_rows(path, run_ids, limit):
    buckets = {key: [] for key in run_ids}
    pattern = control_plane._tool_ref_prescreen_pattern(run_ids)
    for number, text in control_plane.iter_prescreened_tool_index_lines(path, pattern):
        row = control_plane._decode_line(path, number, text)
        scope = row.get("scope") if isinstance(row.get("scope"), dict) else {}
        key = str(row.get("run_id") or scope.get("run_id") or "")
        if key in buckets and (limit <= 0 or len(buckets[key]) < limit):
            buckets[key].append(row)
    return buckets


# 函数用途: 验证空键的真实坏行投影、已有错误记录、转义、空白、非字符串值与单独 CR。
@pytest.mark.usefixtures("whole_unit")
def test_control_plane_contract(tmp_path, owner, monkeypatch):
    costs = []
    for count in (5_000, 50_000):
        root = resolve_owner_home(tmp_path / str(count), owner).home_dir
        path = tool_output_root(root) / "index.jsonl"
        _write(path, count, "contract")
        with path.open("ab") as handle:
            handle.write(b'{"run_id":"run-a","kind":"control_plane_decode_error","line_number":17}\n'
                         b'{"run_id":" run-a "}\n{"run_id":false,"scope":{"run_id":"run-b"}}\n'
                         b'{"scope":{"run_id":"\\u0072un-a"}}\n{"run_id":true}\n{"run_id":1e2}\n')
        _build(root, [path])
        keys = ("run-a", "run-b", " run-a ", "True", "100.0")
        expected = _original_rows(path, keys, -1)
        assert expected["run-a"][-2]["kind"] == "control_plane_decode_error"
        costs.append(_query(root, path, expected, monkeypatch)["reads"])
        with_empty = _original_rows(path, (*keys, ""), 0)
        errors = [row["line_number"] for row in with_empty[""] if row.get("kind") == "control_plane_decode_error"]
        assert errors == [5, 6]
        _query(root, path, with_empty, monkeypatch)
        with path.open("ab") as handle:
            handle.write(b'{"run_id":"run-a"}\r{"run_id":"run-b"}\n{"run_id":\r"run-a"}\n')
        _build(root, [path])
        _query(root, path, _original_rows(path, keys, 0), monkeypatch)
        with path.open("ab") as handle:
            handle.write(b"\xff\n")
        with pytest.raises(UnicodeDecodeError):
            control_plane.query_tool_output_refs_for_runs(root, run_ids=keys, limit_per_run=1)
        reader._ARTIFACT_PAGES.drain()
    assert abs(costs[0] - costs[1]) <= 5
