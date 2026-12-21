"""正常单户续跑：散件是已有权威，不是停服导回的写出任务。"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import fr_export
from agent_py_agent.agent.user_space import fr_export_state as journal
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space.fr_export_old import FrozenReaders
from agent_py_agent.tests.test_fr_export_resumed_run import R1208, _resume, _write_output

_BUDGET = state._OWNER_STATE_MAX_BYTES
_OLD_DIGEST = """
import hashlib, json, sys
from pathlib import Path
from agent_py_agent.agent.memory_archive.artifact import reader

assert Path(reader.__file__).resolve().is_relative_to(Path.cwd())
output = []
for work, ref, task, execution in json.load(sys.stdin):
    row = reader.read_tool_output_artifact(reader.ReadToolOutputArtifactRequest(
        Path(work), ref, max_chars=0, run_id=execution, task_id=task, request_id=execution))
    assert row['ok'], row.get('error_code')
    data = row['content'].encode()
    output.append([len(data), hashlib.sha256(data).hexdigest()])
print(json.dumps(output))
"""


def _output(root, task, execution, call, size):
    line = f"{call} normal synthetic aggregate record\n"
    body = (line * (size // len(line) + 1))[:size]
    record = _write_output(root, task, execution, call, body)
    blob = Path(record["output_path"]).with_suffix(".blob")
    assert blob.stat().st_size == size
    return blob, record["scoped_call_id"], hashlib.sha256(body.encode()).hexdigest()


def _generation(path):
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mode, st.st_mtime_ns


@pytest.mark.parametrize("sizes", [(_BUDGET + 257,), (_BUDGET * 3 // 5,) * 2],
                         ids=["single-over-eight-mib", "total-over-eight-mib"])
def test_resume_witnesses_large_existing_blobs_and_still_restores_packed_peer(
    tmp_path, monkeypatch, capsys, sizes,
):
    ctx, env, wiring, task, execution, root, peer = _resume(
        tmp_path, monkeypatch, new_execution=True, packed_peer=True,
    )
    peer_root, peer_task, peer_ref = peer
    expected = [_output(root, task, execution, f"after-{i}", size) for i, size in enumerate(sizes)]
    prior = {path: _generation(path) for path, _, _ in expected}
    ids = {stamp[:2] for stamp in prior.values()}
    reads = []
    read = os.read

    def measured_read(fd, size):
        info = os.fstat(fd)
        data = read(fd, size)
        if (info.st_dev, info.st_ino) in ids:
            reads.append((size, len(data)))
        return data

    with monkeypatch.context() as patch:
        patch.setattr(os, "read", measured_read)
        result = wiring.main(["storage", "export-back", "--all", "--json"])
    receipt = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result == 0, receipt
    assert receipt["step"] == "handoff"
    assert wiring.markers(env.root) == ctx.before[wiring.LOCAL]
    assert {path: _generation(path) for path in prior} == prior
    assert reads and max(size for size, _ in reads) <= 1 << 20 and sum(n for _, n in reads) >= sum(sizes)

    paths = [[str(root / "work"), ref, task, execution] for _, ref, _ in expected]
    paths.append([str(peer_root / "work"), peer_ref, peer_task, peer_task])
    with FrozenReaders() as readers:
        tree, child = readers._tree(R1208)
        proc = subprocess.run([sys.executable, "-B", "-X", "gil=0", "-c", _OLD_DIGEST],
                              cwd=tree, env=child, input=json.dumps(paths), text=True,
                              capture_output=True, timeout=90)
    assert proc.returncode == 0, proc.stderr
    peer_text = "只打包的合成工具输出".encode()
    assert json.loads(proc.stdout) == [
        *[[size, digest] for size, (_, _, digest) in zip(sizes, expected, strict=True)],
        [len(peer_text), hashlib.sha256(peer_text).hexdigest()],
    ]


def test_final_witness_conflict_reports_exact_relative_and_keeps_original(tmp_path, monkeypatch, capsys):
    _, env, wiring, task, execution, root, _ = _resume(tmp_path, monkeypatch, new_execution=True)
    blob, _, digest = _output(root, task, execution, "witness-final", 1 << 20)
    relative = blob.relative_to(env.root).as_posix()
    original = fr_export.matches
    before = _generation(blob)
    seen = []

    def final_witness(fd, item):
        if item.relative == relative:
            seen.append(item.relative)
            return False  # 终验看到见证不再匹配，保留合成原件不做改写。
        return original(fd, item)

    monkeypatch.setattr(fr_export, "matches", final_witness)
    assert wiring.main(["storage", "export-back", "--all", "--json"]) == 1
    receipt = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert seen == [relative]
    assert receipt["source_issue"] == {"code": "EXPORT_DOMAIN_CONFLICT", "relative": relative, "count": 1}
    assert _generation(blob) == before and hashlib.sha256(blob.read_bytes()).hexdigest() == digest
    assert wiring.markers(env.root)[0] == "3"


def test_blob_read_failure_still_refuses_handoff_with_the_source_path(tmp_path, monkeypatch, capsys):
    _, env, wiring, task, execution, root, _ = _resume(tmp_path, monkeypatch, new_execution=True)
    blob, _, digest = _output(root, task, execution, "observe-io-error", 1 << 20)
    prior = _generation(blob)
    read = os.read

    def interrupted(fd, count):
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) == prior[:2]:
            raise OSError(errno.EIO, "synthetic tool blob read")
        return read(fd, count)

    with monkeypatch.context() as patch:
        patch.setattr(os, "read", interrupted)
        assert wiring.main(["storage", "export-back", "--all", "--json"]) == 1
    receipt = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert receipt["source_issue"] == {
        "code": "EXPORT_DOMAIN_RUN_SOURCE_UNREADABLE", "relative": blob.relative_to(env.root).as_posix(),
        "count": 1,
    }
    assert receipt["gateway"] == "unchanged" and wiring.markers(env.root)[0] == "3"
    assert _generation(blob) == prior and hashlib.sha256(blob.read_bytes()).hexdigest() == digest


def test_actual_write_page_keeps_existing_eight_mib_budget(tmp_path, monkeypatch):
    _, env, _, task, execution, root, _ = _resume(tmp_path, monkeypatch, new_execution=True)
    path, _, digest = _output(root, task, execution, "capacity", 1 << 20)
    name = "run_tool_output"
    adapter = fr_export.EXPORTERS[name]
    with state._owner(env.root) as owner:
        ticket = state._confirmed_file_row_ticket(owner)
        with state._file_row_snapshot(owner, ticket) as db:
            mark, = [mark for mark, active in fr_export.collect(db, owner.key, ticket.epoch)
                     if active and mark.domain == name]
    source = journal.Source(env.root, mark)
    relative = path.relative_to(env.root).as_posix()
    items = (journal.Output(relative, _BUDGET, digest),
             journal.Output(relative.removesuffix(".blob") + ".json", 1, digest))
    # 只用页描述验证真实写出预算，保留路径、目录和动手写入等其余正常合同。
    checked = replace(adapter, page=lambda _source, _stage, _cursor: journal.Page(items, None))
    monkeypatch.setattr(fr_export, "EXPORTERS", {**fr_export.EXPORTERS, name: checked})
    with pytest.raises(journal.Refusal) as refused:
        fr_export._page(source, fr_export.catalog.DOMAINS[name].export_order[0], 0)
    assert refused.value.code == "EXPORT_DOMAIN_PLAN_INVALID"
